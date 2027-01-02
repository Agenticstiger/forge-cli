# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract with streams, Spark settings or Kafka topics in FLUID 0.7.7, and the same contract
with them in the extensions of 0.8.0, get the same findings of ``fluid validate``, the same steps
of a plan, the same OpenTofu, the same Flink SQL and the same Spark job configs.

Compile and generate only: nothing is applied, nothing runs tofu, and no socket connects.
"""

from __future__ import annotations

import copy
import json
import socket
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build.cli import main
from fluid_build.iac.contract_record import contract_record_yaml
from fluid_build.loader import compose_contract
from fluid_build.spark.compiler import compile_job_config, spark_builds
from fluid_build.streaming.compiler import compile_contract, managed_builds
from tests.build_runners.test_sink_changes import _contract as sink_contract
from tests.spark.conftest import CONTRACT as SPARK_STREAM
from tests.spark.package_fixtures import PACKAGE_CONTRACT

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

ROOT = Path(__file__).parents[1]
PREVIEW = "0.8.0-preview.1"
#: What the operator allows, so that the fixtures plan and generate.
_OPERATOR = {
    "FLUID_SPARK_EXECUTION_ROLE_ALLOWLIST": "arn:aws:iam::000000000001:role/,"
    "arn:aws:iam::123456789012:role/",
    "FLUID_SPARK_TARGET_ALLOWLIST": "emr-serverless:00fexampleapp0001,"
    "emr-ec2:j-2AXXXXXXGAPLF,"
    "emr-eks:abcdefghij0123456789klmno,"  # pragma: allowlist secret - an id
    "msk:arn:aws:kafka:eu-west-1:000000000001:cluster/commerce-events/"
    "0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d-1",
    "FLUID_SPARK_CONTRACT_SQL_ALLOWLIST": "commerce.orders-stream/compact-orders",
    "FLUID_SPARK_PACKAGE_ALLOWLIST": "s3://commerce-artifacts/code/",
    "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST": "schema-registry.example.internal,"
    "schema-registry.example.com,msk.example,example.internal",
    # Which variable may go to which host; no value of one stands here.
    "FLUID_ACQUISITION_SECRET_REF_ALLOWLIST": "SCHEMA_REGISTRY_AUTH@schema-registry.example."  # pragma: allowlist secret
    "internal,SCHEMA_REGISTRY_API_SECRET@schema-registry.example.com",  # pragma: allowlist secret
    "KAFKA_BOOTSTRAP_SERVERS": "msk.example:9098",
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_CONFIG_FILE": "/dev/null",
    "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
}


def _file(path: str) -> Callable[[], Dict[str, Any]]:
    return lambda: compose_contract(ROOT / path).document


def _topics() -> Dict[str, Any]:
    """A Kafka topic with its settings, a registry and Protobuf numbers."""
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "bike.trips",
        "name": "Bike trips",
        "metadata": {"owner": {"team": "bike-data"}},
        "exposes": [
            {
                "exposeId": "trips",
                "kind": "table",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": "trips", "host": "msk.example:9098"},
                    "serialization": {"value": "protobuf"},
                    "properties": {
                        "topic": {"partitions": 3, "key": ["trip_id"]},
                        "registry": {"kind": "glue", "registryName": "bike"},
                    },
                },
                "contract": {
                    "schema": [
                        {
                            "name": "trip_id",
                            "type": "string",
                            "required": True,
                            "protobuf": {"field": 1},
                        },
                        {"name": "minutes", "type": "int", "protobuf": {"field": 2}},
                    ]
                },
            }
        ],
    }


def _spark_stream() -> Dict[str, Any]:
    contract = copy.deepcopy(SPARK_STREAM)
    spark = contract["builds"][0]["properties"]["parameters"]["spark"]
    spark["executionRoleArn"] = "arn:aws:iam::000000000001:role/orders-spark"
    spark["applicationId"] = "00fexampleapp0001"
    return contract


def _spark_package() -> Dict[str, Any]:
    return copy.deepcopy(PACKAGE_CONTRACT)


def _cdc() -> Dict[str, Any]:
    return sink_contract(changes="apply")


#: Each contract of 0.7.7 in ``examples/`` and ``tests/fixtures`` that uses one of these parts,
#: then one for each part that none of them has.
CONTRACTS: Dict[str, Tuple[Callable[[], Dict[str, Any]], Tuple[str, ...]]] = {
    "flink": (_file("examples/flink-iceberg/contract.fluid.yaml"), ()),
    "flink-order-items": (
        _file("examples/flink-iceberg/shapes/order-items/contract.fluid.yaml"),
        (),
    ),
    "flink-orders-nested": (
        _file("examples/flink-iceberg/shapes/orders-nested/contract.fluid.yaml"),
        (),
    ),
    "aws-streaming": (_file("tests/fixtures/packaging/aws_streaming_iceberg_077.yaml"), ()),
    "produced-protobuf": (
        _file("tests/fixtures/schema_registry/produced_protobuf_077.yaml"),
        ("--provider", "aws"),
    ),
    "produced-subjects": (
        _file("tests/fixtures/schema_registry/produced_subjects_077.yaml"),
        ("--provider", "aws"),
    ),
    "made-up-topics": (_topics, ("--provider", "kafka")),
    "made-up-spark-stream": (_spark_stream, ()),
    "made-up-spark-package": (_spark_package, ()),
    "made-up-change-capture": (_cdc, ()),
}


def forms(name: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The contract ``name`` of 0.7.7, and the same one as ``into_extensions`` moves it."""
    old = CONTRACTS[name][0]()
    moved, left = ext.into_extensions(old)
    assert left == [], left
    new = {**moved, "fluidVersion": PREVIEW}
    required = [extension for extension, _path in ext.required_by(new)]
    if required:
        new["requiredExtensions"] = required
    return old, new


def test_every_contract_with_a_part_is_listed() -> None:
    held = {ext.STREAMS, ext.SPARK, ext.KAFKA}
    found = set()
    for folder in ("examples", "tests/fixtures"):
        for path in (ROOT / folder).rglob("*.y*ml"):
            try:
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, yaml.YAMLError):
                continue  # a template, or several documents
            if not isinstance(document, dict) or document.get("fluidVersion") != "0.7.7":
                continue
            if any(move.target[1] in held for move in ext.moves(document)):
                found.add(str(path.relative_to(ROOT)))
    listed = {
        "examples/flink-iceberg/contract.fluid.yaml",
        "examples/flink-iceberg/shapes/order-items/contract.fluid.yaml",
        "examples/flink-iceberg/shapes/orders-nested/contract.fluid.yaml",
        "tests/fixtures/packaging/aws_streaming_iceberg_077.yaml",
        "tests/fixtures/schema_registry/produced_protobuf_077.yaml",
        "tests/fixtures/schema_registry/produced_subjects_077.yaml",
    }
    assert found == listed


@pytest.fixture
def operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    for variable in ("FLUID_PROVIDER", "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(variable, raising=False)
    for variable, value in _OPERATOR.items():
        monkeypatch.setenv(variable, value)

    def refused(*_args: Any) -> None:
        raise OSError("no test of the forms connects anywhere")

    monkeypatch.setattr(socket.socket, "connect", refused)
    return tmp_path


def _run(
    home: Path, monkeypatch: pytest.MonkeyPatch, name: str, argv: str
) -> Dict[str, Tuple[Any, Path]]:
    """The exit code of ``fluid <argv>`` and the folder of it, for each form."""
    found = {}
    for form, contract in zip(("old", "new"), forms(name), strict=True):
        folder = home / form / "product"
        folder.mkdir(parents=True)
        (folder / "contract.fluid.yaml").write_text(
            yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
        )
        monkeypatch.chdir(folder)
        found[form] = (main(argv.split()), folder)
    return found


def _as_0_7_7(text: str) -> str:
    """``text`` with each place of an extension as 0.7.7 names it."""
    places = (
        (f"extensions.{ext.SPARK}.parameters", "parameters.spark"),
        (f"extensions.{ext.STREAMS}.flinkManagement", "parameters.flink.management"),
        (f"extensions.{ext.STREAMS}.changes", "sink.changes"),
        (f"extensions.{ext.STREAMS}.", ""),
        (f"extensions.{ext.KAFKA}.", ""),
        ("properties.", ""),
    )
    for new, old in places:
        text = text.replace(new, old)
    return text.replace(PREVIEW, "0.7.7")


@pytest.mark.parametrize("name", CONTRACTS)
def test_validate_says_nothing_new(
    operator: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    found = _run(operator, monkeypatch, name, "validate contract.fluid.yaml --report report.json")

    said: Dict[str, List[Tuple[str, str]]] = {}
    for form, (_code, folder) in found.items():
        report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        said[form] = sorted(
            (issue["severity"], _as_0_7_7(issue["message"]))
            for issue in report["issues"]
            if issue["severity"] in ("error", "warning")
        )
    assert said["new"] == said["old"]
    assert found["new"][0] == found["old"][0]


def _held_at(held: Any, new: str) -> Any:
    """What an extension holds at ``new``: one member, or one below it."""
    for step in new.split("/"):
        held = held.get(step) if isinstance(held, dict) else None
    return held


def _put_back(node: Any) -> Any:
    """``node`` of a step with each part of the extensions at its place of 0.7.7, and without the
    extensions: a step repeats parts of the contract, which the plan holds as written."""
    if isinstance(node, list):
        return [_put_back(item) for item in node]
    if not isinstance(node, dict):
        return node
    node = {key: _put_back(value) for key, value in node.items() if key != "requiredExtensions"}
    extensions = dict(node.get("extensions") or {})
    for name, entry in ext._entries().items():
        held = extensions.pop(name, {})
        for row in entry["moves"]:
            # An extension of the contract and one of a build may name a part alike.
            if row["at"] in ("contract", "builds/*") and (row["at"] == "contract") != (
                "fluidVersion" in node
            ):
                continue
            value = _held_at(held, row["new"])
            if value is None:
                continue
            *way, member = row["old"].split("/")
            at = node
            for step in way:
                at[step] = dict(at.get(step) or {})
                at = at[step]
            at[member] = value
    node.pop("extensions", None)
    if extensions:
        node["extensions"] = extensions
    return node


def _alike(value: Any, folder: Path) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    text = text.replace(str(folder.resolve()), "<folder>").replace(str(folder), "<folder>")
    return text.replace(PREVIEW, "0.7.7")


@pytest.mark.parametrize("name", CONTRACTS)
def test_the_same_steps_of_a_plan(
    operator: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # Reading a subject of a registry asks the cloud; both forms ask the same.
    monkeypatch.setattr(
        "fluid_build.schema_registry.verify.attach_registry_checks", lambda plan, *a, **k: plan
    )
    argv = " ".join(("plan contract.fluid.yaml --out plan.json", *CONTRACTS[name][1]))

    found = _run(operator, monkeypatch, name, argv)

    steps = {}
    for form, (code, folder) in found.items():
        assert code == 0
        plan = (folder / "plan.json").read_text(encoding="utf-8")
        assert ext.READ_MARK not in plan
        steps[form] = _alike(_put_back(json.loads(plan)["actions"]), folder)
    assert steps["new"] == steps["old"]


@pytest.mark.parametrize("name", CONTRACTS)
def test_the_same_opentofu(operator: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    argv = " ".join(("generate iac contract.fluid.yaml --out tofu", *CONTRACTS[name][1]))

    found = _run(operator, monkeypatch, name, argv)

    modules = {}
    for form, (code, folder) in found.items():
        files = sorted((folder / "tofu").rglob("*.tf.json"))
        texts = [json.loads(path.read_text(encoding="utf-8")) for path in files]
        # The copy of the contract beside a table keeps no extension's content: it differs, and
        # is compared below.
        modules[form] = (code, _alike(_without_copies(texts), folder))
    assert modules["new"] == modules["old"]
    # A managed Flink job creates its table itself, so its module holds nothing to provision.
    assert modules["old"][0] == (1 if name.startswith("flink") else 0), modules["old"]


def _without_copies(node: Any) -> Any:
    if isinstance(node, list):
        return [_without_copies(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {k: _without_copies(v) for k, v in node.items() if k != "fluid_contract"}


@pytest.mark.parametrize("name", CONTRACTS)
def test_the_same_flink_sql_spark_jobs_and_record(operator: Path, name: str) -> None:
    old, new = forms(name)
    read = ext.for_engines(new)

    flink = [
        [(a.digest, a.sql, a.resources, a.plan_action(1)) for a in compile_contract(contract)]
        for contract in (old, read)
    ]
    spark = [
        [
            compile_job_config(contract, build, account_ref="000000000001").text
            for build in spark_builds(contract)
        ]
        for contract in (old, read)
    ]
    assert len(managed_builds(read)) == len(managed_builds(old))
    assert flink[1] == flink[0]
    assert spark[1] == spark[0]
    # The copy beside a table holds no extension's content; everything else of it is the same.
    records = [
        _without_extensions(yaml.safe_load(contract_record_yaml(contract, sort_keys=True)))
        for contract in (ext.into_extensions(old)[0], read)
    ]
    assert _alike(records[1], ROOT) == _alike(records[0], ROOT)


def _without_extensions(node: Any) -> Any:
    if isinstance(node, list):
        return [_without_extensions(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {
        key: _without_extensions(value)
        for key, value in node.items()
        if key not in ("extensions", "requiredExtensions")
    }


def test_the_contracts_cover_what_the_lanes_compile() -> None:
    compiled = {"flink": 0, "spark": 0}
    for name in CONTRACTS:
        _old, new = forms(name)
        read = ext.for_engines(new)
        compiled["flink"] += len(managed_builds(read))
        compiled["spark"] += len(spark_builds(read))
    assert compiled["flink"] >= 3 and compiled["spark"] >= 3
