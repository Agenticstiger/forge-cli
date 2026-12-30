# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Everything that writes to a table in ``<account>-fluid-data`` asks whose the bucket is: the jobs
whose roles forge makes, by a condition on each statement, and a managed stream, before it starts.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

from fluid_build.cli import main
from tests.iac.test_default_bucket import (
    _S3,
    ACCOUNT,
    BUCKET,
    SHARED,
    _the_aws_packages,
)  # noqa: F401
from tests.iac.test_iac_aws_spark_infra import CONTRACT as SPARK
from tests.iac.test_iac_aws_spark_infra import _runtime, emit, operator_policy  # noqa: F401
from tests.iac.test_iac_iceberg_maintenance import SPARK_BLOCK

pytestmark = [pytest.mark.unit, pytest.mark.provider]

CALLER = "${data.aws_caller_identity.fluid_lf_caller.account_id}"


def _on_the_default_bucket(data: Dict[str, Any]) -> Iterator[Tuple[str, str, List[Any]]]:
    """``(document, sid, the owners it asks for)`` of each statement that names the bucket."""
    for name, document in (data.get("aws_iam_policy_document") or {}).items():
        for statement in document.get("statement") or []:
            on_s3 = any(str(action).startswith("s3:") for action in statement["actions"])
            if on_s3 and "-fluid-data" in json.dumps(statement.get("resources"), default=str):
                asked = [
                    [str(value) for value in condition["values"]]
                    for condition in statement.get("condition", [])
                    if condition["variable"] == "s3:ResourceAccount"
                ]
                yield name, str(statement.get("sid")), asked


@pytest.mark.parametrize("named", [False, True], ids=["left-out", "written-out"])
@pytest.mark.parametrize("runtime", ["emr-serverless", "glue", "emr-eks", "emr-ec2"])
def test_each_role_of_a_spark_job_reaches_the_bucket_only_while_it_is_owned(
    runtime: str, named: bool
) -> None:
    """The job, its scheduler and the maintenance of its table, as one contract makes them."""
    contract = _runtime(copy.deepcopy(SPARK), runtime)
    contract["builds"][0]["properties"]["stream"]["trigger"] = {"availableNow": True}
    if runtime != "glue":  # its one job is the build's own
        contract["exposes"][0]["iceberg"] = {"maintenance": copy.deepcopy(SPARK_BLOCK)}
    location = contract["exposes"][0]["binding"]["location"]
    location["path"] = "commerce.orders-stream/order_lines/"
    if named:
        location["bucket"] = BUCKET
        contract["exposes"][0]["binding"]["packaging"] = SHARED["packaging"]
    else:
        del location["bucket"]
    _, data = emit(contract)
    found = list(_on_the_default_bucket(data))
    assert {name.rsplit("_", 1)[1] for name, _, _ in found} == {"access", "caller"}
    for name, sid, asked in found:
        assert asked == [[ACCOUNT if named else CALLER]], f"{name}: {sid}"


def test_a_managed_stream_asks_before_it_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.cli import _default_bucket, apply
    from fluid_build.streaming import runtime
    from tests.streaming.conftest import EXAMPLE_ALLOWLISTS

    def started(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("the apply went on after the refusal")

    example = Path(__file__).resolve().parents[2] / "examples/flink-iceberg/contract.fluid.yaml"
    contract = yaml.safe_load(example.read_text(encoding="utf-8"))
    contract["exposes"][0]["binding"]["location"]["bucket"] = BUCKET
    for name, value in EXAMPLE_ALLOWLISTS.items():
        monkeypatch.setenv(name, value)
    s3 = _S3(403, 200)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_default_bucket, "_aws", s3)
    monkeypatch.setattr(runtime, "reconcile", started)
    monkeypatch.setattr(apply, "_run_apply_hooks_for_source", started)
    Path("contract.fluid.yaml").write_text(json.dumps(contract), encoding="utf-8")
    try:
        code = main(["apply", "contract.fluid.yaml", "--yes"])
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    said = " ".join((captured.out + captured.err).split())
    assert code == 1 and s3.asked, said
    assert "apply_default_bucket_refused" in said.lower() and BUCKET in said
