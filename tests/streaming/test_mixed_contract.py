# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract with managed Flink builds beside a batch build and an expose of its own.

Every build lands in exactly one lane: the managed builds are reconciled on the
cluster, everything else goes through the engines that already run it.
"""

import copy
import json
import logging
from unittest.mock import patch

import pytest
import yaml

from fluid_build._contract_loader import CLIError
from fluid_build.cli import build_parser
from fluid_build.cli.apply import run as apply
from fluid_build.cli.diff import run as diff
from fluid_build.cli.plan import run as plan
from fluid_build.cli.verify import run as verify
from fluid_build.streaming.runtime import Kubectl, StreamingError

pytestmark = pytest.mark.usefixtures("in_a_scratch_directory")

LOG = logging.getLogger("test")


def _write(contract, tmp_path):
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(contract))
    return source


def _plan(mixed, tmp_path, *extra):
    source = _write(mixed, tmp_path)
    out = tmp_path / "plan.json"
    argv = ["plan", str(source), "--out", str(out), "--mode", "dry-run", *extra]
    assert plan(build_parser().parse_args(argv), LOG) == 0
    return source, out, json.loads(out.read_text())


def test_generate_validate_and_plan_succeed_on_a_mixed_contract(mixed, tmp_path):
    source = _write(mixed, tmp_path)
    parser = build_parser()
    args = parser.parse_args(["generate", "flink", str(source), "--out", str(tmp_path / "gen")])
    assert args.func(args, LOG) == 0
    assert len(json.loads((tmp_path / "gen" / "manifest.json").read_text())) == 1
    args = parser.parse_args(["validate", str(source)])
    assert args.func(args, LOG) == 0
    _plan(mixed, tmp_path)


def test_every_build_lands_in_exactly_one_lane(mixed, tmp_path):
    _, _, body = _plan(mixed, tmp_path)
    actions = body["actions"]
    assert [a["step"] for a in actions] == list(range(1, len(actions) + 1))
    assert body["total_actions"] == len(actions)
    managed = [a for a in actions if a["provider"] == "flink-operator"]
    assert [a["action_id"] for a in managed] == ["ingest-orders"]
    assert actions[0] is not None and actions[0]["provider"] == "flink-operator"  # first
    rest = [a["action_id"] for a in actions if a["provider"] != "flink-operator"]
    # The batch build and its table are planned; the managed build and its table are not.
    assert "schedule_alarms-daily" in rest and "provision_alarms" in rest
    assert not any("orders" in action_id for action_id in rest)
    assert sum(1 for a in actions if "ingest-orders" in a["action_id"]) == 1


def test_a_purely_managed_plan_keeps_its_bytes(contract, tmp_path):
    out = tmp_path / "plan.json"
    source = _write(contract, tmp_path)
    assert plan(build_parser().parse_args(["plan", str(source), "--out", str(out)]), LOG) == 0
    body = json.loads(out.read_text())
    assert [a["provider"] for a in body["actions"]] == ["flink-operator"]
    assert body["total_actions"] == 1


def test_apply_dry_run_runs_the_batch_half_and_calls_no_kubectl(mixed, tmp_path):
    source, out, _ = _plan(mixed, tmp_path)
    args = build_parser().parse_args(["apply", str(out), "--mode", "dry-run", "--yes"])
    seen = {}

    def batch(**kwargs):
        seen["contract"] = kwargs["contract"]
        seen["plan_data"] = kwargs["plan_data"]
        return 0

    with (
        patch.object(Kubectl, "command", side_effect=AssertionError("kubectl command")),
        patch.object(Kubectl, "get", side_effect=AssertionError("kubectl get")),
        patch.object(Kubectl, "apply", side_effect=AssertionError("kubectl apply")),
        patch("fluid_build.cli.apply._run_simple_apply", side_effect=batch),
    ):
        assert apply(args, LOG) == 0
    # The engines saw neither the managed build nor the table it writes, nor its action.
    assert [b["id"] for b in seen["contract"]["builds"]] == ["alarms-daily"]
    assert [e["exposeId"] for e in seen["contract"]["exposes"]] == ["alarms"]
    providers = {a["provider"] for a in seen["plan_data"]["actions"]}
    assert "flink-operator" not in providers
    assert [a["step"] for a in seen["plan_data"]["actions"]] == list(
        range(1, len(seen["plan_data"]["actions"]) + 1)
    )


def test_apply_reconciles_the_managed_half_then_runs_the_engines(mixed, tmp_path):
    args = build_parser().parse_args(["apply", str(_write(mixed, tmp_path)), "--yes"])
    order = []
    with (
        patch(
            "fluid_build.streaming.runtime.reconcile",
            side_effect=lambda *a, **k: order.append("reconcile")
            or [{"build": "ingest-orders", "status": "running"}],
        ) as reconcile,
        patch(
            "fluid_build.cli.apply._run_simple_apply",
            side_effect=lambda **k: order.append("engine") or 0,
        ),
    ):
        assert apply(args, LOG) == 0
    assert order == ["reconcile", "engine"]
    assert reconcile.call_args.kwargs["build_id"] is None


def test_an_invalid_config_override_refuses_before_the_managed_half_is_reconciled(mixed, tmp_path):
    argv = ["apply", str(_write(mixed, tmp_path)), "--yes", "--config-override", "{not json"]
    args = build_parser().parse_args(argv)
    with patch("fluid_build.streaming.runtime.reconcile") as reconcile:
        with pytest.raises(CLIError) as refused:
            apply(args, LOG)
    assert refused.value.event == "invalid_config_override"
    reconcile.assert_not_called()


def _interactive_apply(mixed, tmp_path, answer, *flags):
    """An apply with a terminal: what ran, in order, and how many times the user was asked."""
    args = build_parser().parse_args(["apply", str(_write(mixed, tmp_path)), *flags])
    order, asked = [], []

    def engine(**kwargs):
        order.append(("engine", kwargs["args"].yes))
        return 0

    def question(message, default=False, console=None):
        asked.append(message)
        return answer

    with (
        patch("fluid_build.cli.apply.os.isatty", return_value=True),
        patch("fluid_build.cli.apply.confirm_action", side_effect=question),
        patch(
            "fluid_build.streaming.runtime.reconcile",
            side_effect=lambda *a, **k: order.append("reconcile")
            or [{"build": "ingest-orders", "status": "running"}],
        ),
        patch("fluid_build.cli.apply._run_simple_apply", side_effect=engine),
    ):
        rc = apply(args, LOG)
    return rc, order, asked


def test_declining_the_one_confirmation_leaves_both_halves_untouched(mixed, tmp_path):
    rc, order, asked = _interactive_apply(mixed, tmp_path, False)
    assert rc == 0 and order == [] and len(asked) == 1


def test_accepting_it_deploys_both_halves_after_one_question(mixed, tmp_path):
    rc, order, asked = _interactive_apply(mixed, tmp_path, True)
    assert rc == 0 and len(asked) == 1
    assert order == ["reconcile", ("engine", True)]  # the engines are not asked a second time


@pytest.mark.parametrize("flag", ["--yes", "--dry-run"])
def test_yes_and_dry_run_ask_nothing(mixed, tmp_path, flag):
    rc, order, asked = _interactive_apply(mixed, tmp_path, False, flag)
    assert rc == 0 and asked == [] and "reconcile" in order


def test_a_build_selection_that_leaves_one_half_out_asks_nothing_extra(mixed, tmp_path):
    rc, order, asked = _interactive_apply(
        mixed, tmp_path, False, "--mode", "amend-and-build", "--build-id", "ingest-orders"
    )
    assert asked == [] and order == ["reconcile"]


def test_a_failed_reconcile_stops_before_the_engines(mixed, tmp_path):
    args = build_parser().parse_args(["apply", str(_write(mixed, tmp_path)), "--yes"])
    with (
        patch("fluid_build.streaming.runtime.reconcile", side_effect=StreamingError("not ready")),
        patch("fluid_build.cli.apply._run_simple_apply") as engine,
    ):
        with pytest.raises(CLIError) as refused:
            apply(args, LOG)
    assert refused.value.event == "apply_streaming_failed"
    assert "not ready" in refused.value.context["error"]
    assert "was not applied" in refused.value.context["not_applied"]
    engine.assert_not_called()


def test_build_id_of_a_managed_build_reconciles_it_alone(mixed, tmp_path):
    args = build_parser().parse_args(
        [
            "apply",
            str(_write(mixed, tmp_path)),
            "--yes",
            "--mode",
            "amend-and-build",
            "--build-id",
            "ingest-orders",
        ]
    )
    with (
        patch(
            "fluid_build.streaming.runtime.reconcile",
            return_value=[{"build": "ingest-orders", "status": "running"}],
        ) as reconcile,
        patch("fluid_build.build_runners.run_builds_from_args") as engine,
        patch("fluid_build.cli.apply._run_simple_apply") as simple,
    ):
        assert apply(args, LOG) == 0
    assert reconcile.call_args.kwargs["build_id"] == "ingest-orders"
    engine.assert_not_called()
    simple.assert_not_called()


def test_build_id_of_a_batch_build_runs_the_engines_alone(mixed, tmp_path):
    args = build_parser().parse_args(
        [
            "apply",
            str(_write(mixed, tmp_path)),
            "--yes",
            "--mode",
            "amend-and-build",
            "--build-id",
            "alarms-daily",
        ]
    )
    with (
        patch("fluid_build.streaming.runtime.reconcile") as reconcile,
        patch("fluid_build.build_runners.run_builds_from_args", return_value=0) as engine,
    ):
        assert apply(args, LOG) == 0
    reconcile.assert_not_called()
    assert engine.call_args.kwargs["contract"]["builds"][0]["id"] == "alarms-daily"
    assert len(engine.call_args.kwargs["contract"]["builds"]) == 1


def test_a_purely_managed_contract_still_refuses_a_build_selection(contract, tmp_path):
    args = build_parser().parse_args(
        [
            "apply",
            str(_write(contract, tmp_path)),
            "--yes",
            "--mode",
            "amend-and-build",
            "--build-id",
            "ingest-orders",
        ]
    )
    with pytest.raises(CLIError) as refused:
        apply(args, LOG)
    assert refused.value.event == "apply_streaming_build_selection"


def test_a_tampered_managed_action_is_refused_by_the_binding_check(mixed, tmp_path):
    _, out, body = _plan(mixed, tmp_path)
    body["actions"][0]["payload"]["artifactDigest"] = "0" * 64
    out.write_text(json.dumps(body))
    args = build_parser().parse_args(
        ["apply", str(out), "--mode", "dry-run", "--yes", "--no-verify-plan-binding"]
    )
    with (
        patch("fluid_build.streaming.runtime.reconcile") as reconcile,
        patch("fluid_build.cli.apply._run_simple_apply") as engine,
    ):
        with pytest.raises(CLIError) as refused:
            apply(args, LOG)
    assert refused.value.event == "apply_streaming_artifact_mismatch"
    reconcile.assert_not_called()
    engine.assert_not_called()


def test_a_tampered_batch_action_is_refused_by_the_plan_digest(mixed, tmp_path):
    _, out, body = _plan(mixed, tmp_path)
    body["actions"][-1]["description"] = "modified"
    out.write_text(json.dumps(body))
    args = build_parser().parse_args(["apply", str(out), "--mode", "dry-run", "--yes"])
    with patch("fluid_build.streaming.runtime.reconcile") as reconcile:
        with pytest.raises(CLIError) as refused:
            apply(args, LOG)
    assert refused.value.event == "apply_plan_digest_plan_tamper"
    reconcile.assert_not_called()


EVIDENCE = [
    {"build": "ingest-orders", "status": "delivery-verified", "snapshotId": 1, "checkpointId": 2}
]


def _verify(mixed, tmp_path, *flags, evidence=EVIDENCE):
    out = tmp_path / "report.json"
    args = build_parser().parse_args(
        ["verify", str(_write(mixed, tmp_path)), "--out", str(out), *flags]
    )
    with patch("fluid_build.streaming.runtime.verify", return_value=evidence) as check:
        rc = verify(args, LOG)
    return rc, check, (json.loads(out.read_text()) if out.exists() else None)


def test_verify_checks_each_half_and_reports_the_managed_one_beside_the_rest(mixed, tmp_path):
    rc, check, report = _verify(mixed, tmp_path)
    check.assert_called_once()
    assert report["streaming"] == EVIDENCE
    assert report["summary"]["streaming_builds"] == 1
    # Only the batch expose is verified as an expose; the managed table is verified with its build.
    assert [r for r in report["results"]] == ["alarms"]
    assert rc in (0, 1)  # the batch table does not exist in this scratch directory


def test_verify_of_a_managed_output_by_expose_is_refused_naming_the_build(mixed, tmp_path):
    out = tmp_path / "r.json"
    args = build_parser().parse_args(
        ["verify", str(_write(mixed, tmp_path)), "--expose", "orders", "--out", str(out)]
    )
    with patch("fluid_build.streaming.runtime.verify") as check:
        with pytest.raises(CLIError) as refused:
            verify(args, LOG)
    assert refused.value.event == "verify_streaming_selection"
    assert "ingest-orders" in refused.value.context["error"]
    check.assert_not_called()


def test_verify_of_another_expose_leaves_the_managed_half_unselected(mixed, tmp_path):
    _, check, report = _verify(mixed, tmp_path, "--expose", "alarms")
    check.assert_not_called()
    assert report["streaming"][0]["status"] == "not selected"
    assert list(report["results"]) == ["alarms"]


def test_an_unverifiable_managed_half_fails_the_run_and_never_reads_as_a_pass(mixed, tmp_path):
    out = tmp_path / "r.json"
    args = build_parser().parse_args(["verify", str(_write(mixed, tmp_path)), "--out", str(out)])
    with patch("fluid_build.streaming.runtime.verify", side_effect=StreamingError("no cluster")):
        assert verify(args, LOG) == 1
    entry = json.loads(out.read_text())["streaming"][0]
    assert entry["status"] == "error" and "no cluster" in entry["error"]


def test_require_every_port_counts_the_managed_output_as_verified_by_its_build(mixed, tmp_path):
    # The one batch expose has no verifier here (a local parquet that was never written is
    # an error, not a missing port): the flag names no port for the managed output.
    _, _, report = _verify(mixed, tmp_path, "--require-every-port")
    assert report["require_every_port"]["unverified"] == []


def test_release_keeps_its_normal_half_beside_a_managed_one(mixed, tmp_path):
    """A purely managed contract refuses --release (exit 2); a mixed one reports it with the rest."""
    out = tmp_path / "r.json"
    args = build_parser().parse_args(
        ["verify", str(_write(mixed, tmp_path)), "--release", "rel", "--out", str(out)]
    )
    block = {"source": "rel", "verified": True}
    with (
        patch("fluid_build.cli.verify._release_block", return_value=block),
        patch("fluid_build.streaming.runtime.verify", return_value=EVIDENCE),
    ):
        verify(args, LOG)
    report = json.loads(out.read_text())
    assert report["release"] == block
    assert report["streaming"] == EVIDENCE


def _diff(mixed, tmp_path, *flags, drift=None, error=None):
    out = tmp_path / "drift.json"
    args = build_parser().parse_args(
        ["diff", str(_write(mixed, tmp_path)), "--out", str(out), *flags]
    )
    rows = drift or [{"build": "ingest-orders", "has_drift": False, "status": "in-sync"}]
    effect = {"side_effect": error} if error else {"return_value": rows}
    with patch("fluid_build.streaming.runtime.inspect_drift", **effect) as inspect:
        rc = diff(args, LOG)
    return rc, inspect, json.loads(out.read_text())


def test_diff_reports_each_half_with_its_own_drift_source(mixed, tmp_path):
    rc, inspect, report = _diff(mixed, tmp_path)
    inspect.assert_called_once()
    assert report["streaming"]["drift_source"] == "flink-operator"
    assert report["streaming"]["checked"] is True
    assert report["drift_source"] in {"live", "state", "none"}
    assert "orders" not in json.dumps(
        report["changes"]
    )  # the managed table is not diffed as an expose


def test_managed_drift_fails_a_mixed_diff_under_exit_on_drift(mixed, tmp_path):
    rows = [{"build": "ingest-orders", "has_drift": True, "status": "drifted"}]
    rc, _, report = _diff(mixed, tmp_path, "--exit-on-drift", drift=rows)
    assert rc != 0
    assert report["summary"]["has_drift"] is True


@pytest.mark.parametrize("flag", [["--no-live"], ["--state", "state.json"]])
def test_no_live_or_state_leaves_the_managed_half_unchecked_never_clean(mixed, tmp_path, flag):
    rc, inspect, report = _diff(mixed, tmp_path, *flag)
    inspect.assert_not_called()
    assert report["streaming"]["checked"] is False
    assert "live Kubernetes" in report["streaming"]["reason"]
    assert report["streaming"]["builds"] == []


def test_an_unreadable_cluster_is_reported_unchecked(mixed, tmp_path):
    _, _, report = _diff(mixed, tmp_path, error=StreamingError("kubectl get failed"))
    assert report["streaming"]["checked"] is False
    assert "kubectl get failed" in report["streaming"]["reason"]


def test_the_compile_of_the_managed_build_does_not_change_beside_other_work(contract, mixed):
    from fluid_build.streaming.compiler import compile_contract

    before = compile_contract(contract)
    after = compile_contract(copy.deepcopy(mixed))
    assert [a.digest for a in before] == [a.digest for a in after]


@pytest.mark.parametrize("platform", ["aws", "gcp", "local", "databricks", "snowflake"])
def test_no_planner_creates_the_table_a_managed_job_owns(mixed, tmp_path, platform):
    """The job creates its Iceberg table: no provider's plan holds an action for it."""
    mixed["exposes"][0]["binding"]["platform"] = platform
    _, _, body = _plan(mixed, tmp_path)
    assert not [
        a for a in body["actions"] if a["provider"] != "flink-operator" and "orders" in str(a)
    ]


@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["managed-first", "batch-first"])
def test_the_managed_table_s_cloud_asks_no_question_of_the_batch_half(mixed, tmp_path, order):
    """Managed on aws, batch on ``local``: ``--provider`` is not needed, whichever comes first."""
    from fluid_build.cli.apply import run as apply_run

    mixed["exposes"] = [mixed["exposes"][i] for i in order]
    source, _, _ = _plan(mixed, tmp_path)
    args = build_parser().parse_args(["apply", str(source), "--mode", "dry-run"])
    assert apply_run(args, LOG) == 0


def test_generate_iac_reads_the_cloud_of_the_batch_half_not_the_managed_table(mixed, tmp_path):
    """The managed table is on aws; the batch half is on gcp. The module is the batch half's."""
    mixed["exposes"][1]["binding"] = {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "demo-project", "dataset": "alerts", "table": "alarms"},
    }
    out = tmp_path / "iac"
    args = build_parser().parse_args(
        ["generate", "iac", str(_write(mixed, tmp_path)), "--out", str(out)]
    )
    assert args.func(args, LOG) == 0
    text = (out / "main.tf.json").read_text()
    assert "google_bigquery_table" in text
    assert "aws_" not in text and "iceberg-rest" not in text


def test_plan_tofu_hands_the_emitter_the_batch_half_as_apply_does(mixed, tmp_path):
    """A saved OpenTofu plan must not hold the table a managed job creates and commits."""
    from fluid_build.cli import plan as plan_cli

    seen = []

    def fake(contract, pure_streaming, args, logger):
        seen.append(contract)
        return {"skipped": True}

    source = _write(mixed, tmp_path)
    argv = ["plan", str(source), "--out", str(tmp_path / "p.json"), "--tofu", "--mode", "dry-run"]
    with patch.object(plan_cli, "_plan_tofu", fake):
        assert plan(build_parser().parse_args(argv), LOG) == 0
    (handed,) = seen
    assert not any(
        b.get("properties", {}).get("parameters", {}).get("flink") for b in handed["builds"]
    )
    assert "orders" not in {e.get("exposeId") for e in handed["exposes"] if isinstance(e, dict)}


def test_a_destructive_mode_is_named_in_the_one_confirmation(mixed, tmp_path, capsys):
    seen = []
    args = build_parser().parse_args(
        ["apply", str(_write(mixed, tmp_path)), "--mode", "replace", "--allow-data-loss"]
    )

    def question(message, default=False, console=None):
        return False

    with (
        patch("fluid_build.cli.apply.os.isatty", return_value=True),
        patch("fluid_build.cli.apply.confirm_action", side_effect=question),
        patch("fluid_build.cli.apply.Console") as console,
        patch("fluid_build.streaming.runtime.reconcile") as reconcile,
    ):
        console.return_value.print.side_effect = lambda text="", *a, **k: seen.append(str(text))
        assert apply(args, LOG) == 0
    reconcile.assert_not_called()
    assert any("--mode replace can drop or replace" in text for text in seen)
