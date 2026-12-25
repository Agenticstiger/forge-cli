# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract of managed Flink builds only gives the same output as before mixed contracts.

Each test pins one command's output for ``examples/flink-iceberg``, as recorded from the
v0.47.0 tree, so that the routing of a mixed contract cannot move what a purely managed
one produces.
"""

import json
import logging

import pytest
import yaml

from fluid_build._contract_loader import CLIError
from fluid_build.cli import build_parser
from fluid_build.cli.apply import run as apply
from fluid_build.cli.plan import run as plan

pytestmark = pytest.mark.usefixtures("in_a_scratch_directory")

LOG = logging.getLogger("test")
DIGEST = (
    "2760a0773de8c4efe5fa50cfad792eaf77fcfae74586947187d84a038a346eed"  # pragma: allowlist secret
)


def _source(contract, tmp_path):
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(contract))
    return source


def test_plan_json_is_what_it_was(contract, tmp_path):
    out = tmp_path / "plan.json"
    args = build_parser().parse_args(
        ["plan", str(_source(contract, tmp_path)), "--mode", "dry-run", "--out", str(out)]
    )
    assert plan(args, LOG) == 0
    body = json.loads(out.read_text())
    assert sorted(body) == [
        "actions",
        "attribution",
        "bindingMode",
        "bundleDigest",
        "contentDigest",
        "contract",
        "contract_metadata",
        "format_version",
        "generated_at",
        "mode",
        "planDigest",
        "total_actions",
    ]
    assert body["contract"] == contract  # the whole contract, as written
    assert body["total_actions"] == 1 and body["mode"] == "dry-run"
    (action,) = body["actions"]
    assert sorted(action) == [
        "action_id",
        "action_type",
        "depends_on",
        "id",
        "op",
        "payload",
        "provider",
        "step",
    ]
    assert (action["step"], action["action_id"], action["id"]) == (
        1,
        "ingest-orders",
        "ingest-orders",
    )
    assert (action["provider"], action["op"], action["action_type"], action["depends_on"]) == (
        "flink-operator",
        "flink.reconcile",
        "flink.reconcile",
        [],
    )
    assert sorted(action["payload"]) == ["artifactDigest", "resources", "stateImpact"]
    assert action["payload"]["artifactDigest"] == DIGEST
    assert action["payload"]["stateImpact"] == (
        "savepoint upgrade; no automatic reset or table replacement"
    )


@pytest.mark.parametrize("from_plan", [True, False])
def test_apply_dry_run_prints_the_managed_line_and_nothing_else(
    contract, tmp_path, capsys, from_plan
):
    source = _source(contract, tmp_path)
    target = source
    if from_plan:
        target = tmp_path / "plan.json"
        parsed = build_parser().parse_args(
            ["plan", str(source), "--mode", "dry-run", "--out", str(target)]
        )
        assert plan(parsed, LOG) == 0
    args = build_parser().parse_args(["apply", str(target), "--mode", "dry-run", "--yes"])
    assert apply(args, LOG) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [line for line in lines if line.startswith("Flink ")] == [
        "Flink ingest-orders: planned (delivery requires fluid verify)"
    ]
    assert not [line for line in lines if "simple mode" in line or "Dry Run" in line]


def test_generate_iac_emits_what_it_emitted(contract, tmp_path):
    """No resource: a managed output's Iceberg table and warehouse are the job's, not a module's."""
    out = tmp_path / "iac"
    args = build_parser().parse_args(
        [
            "generate",
            "iac",
            str(_source(contract, tmp_path)),
            "--provider",
            "aws",
            "--out",
            str(out),
        ]
    )
    with pytest.raises(CLIError) as refused:
        args.func(args, LOG)
    assert refused.value.event == "generate_iac_empty_module"
    document = json.loads((out / "main.tf.json").read_text())
    assert sorted(document) == ["data", "terraform"]  # no "resource" key
    assert document["data"] == {"aws_caller_identity": {"fluid_lf_caller": {}}}
