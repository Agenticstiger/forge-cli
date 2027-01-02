# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What every command makes of a container kind that is a slip, of a compute class in a bundle,
of a secret pasted into an alert route and of the places its notes and DAG comments name, in a
contract of FLUID 0.7.7 and in the same one as 0.8.0 writes it."""

from __future__ import annotations

import copy
import json
import logging
import socket
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build._contract_loader import contract_for_engines
from fluid_build.cli import main
from fluid_build.cli._common import CLIError
from tests.build_runners.spark.test_local import local_contract
from tests.cli._schedule_dag_fixtures import DEMO_CONTRACT
from tests.iac.test_iac_aws_iceberg_metadata import CONTRACT as GLUE_TABLE

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

PREVIEW = "0.8.0-preview.1"
VERSIONS = ["0.7.7", PREVIEW]


def _moved(old: Dict[str, Any], version: str) -> Dict[str, Any]:
    """``old``, a contract of 0.7.7, as ``version`` writes it."""
    if version == "0.7.7":
        return old
    new = {**ext.into_extensions(old)[0], "fluidVersion": version}
    required = [name for name, _path in ext.required_by(new)]
    return {**new, "requiredExtensions": required} if required else new


def _product(**members: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "bike.trips",
        "name": "Bike trips",
        "domain": "mobility",
        "metadata": {"layer": "Bronze", "owner": {"team": "bike-data"}},
        "exposes": [
            {
                "exposeId": "trips",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/trips.csv"},
                },
                "contract": {"schema": [{"name": "trip_id", "type": "integer"}]},
            }
        ],
        **members,
    }


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "2000")
    monkeypatch.chdir(tmp_path / "work")
    for variable in ("FLUID_PROVIDER", "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    # A warning said once in a process is said again in each test.
    monkeypatch.setattr("fluid_build.loader._NOTED_OVERLAY_MERGE_WARNINGS", set())

    def refused(*_args: Any) -> None:
        raise OSError("no test here connects anywhere")

    monkeypatch.setattr(socket.socket, "connect", refused)
    return tmp_path / "work"


def _write(work: Path, contract: Dict[str, Any], name: str = "contract.fluid.yaml") -> None:
    (work / name).write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")


def _run(command: str, capsys: Any, caplog: Any) -> "tuple[int, str]":
    """The exit code of ``fluid <command>`` and everything it printed and logged."""
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        code = main(command.split())
    out = capsys.readouterr()
    logged = [
        " ".join(
            str(value)
            for value in (
                record.getMessage(),
                *(vars(record).get(k, "") for k in ("detail", "error")),
            )
        )
        for record in caplog.records
    ]
    return code, " ".join("".join((out.out, out.err, *logged)).split())


# ── container kinds ───────────────────────────────────────────────────────────

#: A kind that is nearly one forge knows, and the one it is nearly.
SLIPS = {
    "Bucket": "bucket",
    "Database": "database",
    "kmskey": "kmsKey",
    "buckets": "bucket",
    "MwaaEnvironment": "mwaaEnvironment",
    "data_base": "database",
    "bukcet": "bucket",
    "schemaRegistries": "schemaRegistry",
    "athenaWorkGroups": "athenaWorkgroup",
}
#: Names of their own.
OTHERS = ["lakehouse", "sqs_queue", "table", "topic", "stream", "queue", "pocket"]


def _packaged(kind: str, mode: str, version: str, *, binding: bool) -> Dict[str, Any]:
    contract = copy.deepcopy(GLUE_TABLE)
    contract["fluidVersion"] = version
    block = {"mode": "isolated", "pool": "platform", "containers": {kind: mode}}
    if binding:
        contract["exposes"][0]["binding"]["packaging"] = block
    else:
        contract["packaging"] = block
    return contract


ACTING = [
    "plan contract.fluid.yaml --out plan.json",
    "apply contract.fluid.yaml --yes",
    "generate iac contract.fluid.yaml --out tofu",
    "bundle contract.fluid.yaml --format tgz --out b.tgz",
    "bundle contract.fluid.yaml --out resolved.yaml",
    "generate artifacts contract.fluid.yaml --out artifacts",
    "policy-check contract.fluid.yaml",
]


@pytest.mark.parametrize("command", ACTING)
@pytest.mark.parametrize("binding", [False, True], ids=["contract", "binding"])
@pytest.mark.parametrize("kind, mode", [("Bucket", "shared"), ("kmskey", "isolated")])
def test_a_slip_in_a_container_kind_stops_every_command(
    work: Path, capsys: Any, caplog: Any, command: str, binding: bool, kind: str, mode: str
) -> None:
    _write(work, _packaged(kind, mode, PREVIEW, binding=binding))

    code, said = _run(command, capsys, caplog)

    assert code != 0
    assert f"containers.{kind} is no container forge knows. Did you mean {SLIPS[kind]}?" in said
    assert not list(work.rglob("*.tf.json")) and not (work / "plan.json").exists()
    assert not (work / "b.tgz").exists() and not (work / "resolved.yaml").exists()


@pytest.mark.parametrize("kind", SLIPS)
def test_every_slip_is_an_error_of_validate_with_the_right_name(
    work: Path, capsys: Any, caplog: Any, kind: str
) -> None:
    _write(work, _packaged(kind, "shared", PREVIEW, binding=False))

    code, said = _run("validate contract.fluid.yaml", capsys, caplog)

    assert code != 0 and f"Did you mean {SLIPS[kind]}?" in said


@pytest.mark.parametrize(
    "command",
    [
        "validate contract.fluid.yaml",
        "plan contract.fluid.yaml --out plan.json",
        "generate iac contract.fluid.yaml --out tofu",
    ],
)
def test_0_7_7_refuses_a_slip_as_before(work: Path, capsys: Any, caplog: Any, command: str) -> None:
    _write(work, _packaged("Bucket", "shared", "0.7.7", binding=False))

    code, said = _run(command, capsys, caplog)

    assert code != 0 and "Bucket" in said and not list(work.rglob("*.tf.json"))


@pytest.mark.parametrize(
    "command",
    [
        "validate contract.fluid.yaml",
        "plan contract.fluid.yaml --out plan.json",
        "generate iac contract.fluid.yaml --out tofu",
        "bundle contract.fluid.yaml --format tgz --out b.tgz",
    ],
)
@pytest.mark.parametrize("binding", [False, True], ids=["contract", "binding"])
def test_a_kind_of_its_own_is_warned_of_by_each_command(
    work: Path, capsys: Any, caplog: Any, command: str, binding: bool
) -> None:
    _write(work, _packaged("sqs_queue", "shared", PREVIEW, binding=binding))

    code, said = _run(command, capsys, caplog)

    assert code == 0, said
    assert (
        "containers.sqs_queue: Forge creates no container of this kind, so nothing was done for it"
        in said
    )


@pytest.mark.parametrize("kind", OTHERS)
def test_a_name_that_is_only_alike_is_no_slip(kind: str) -> None:
    from fluid_build.iac.packaging import container_notes, container_refusal

    contract = _packaged(kind, "shared", PREVIEW, binding=False)

    assert container_refusal(contract) is None
    (note,) = container_notes(contract)
    assert f"containers.{kind}: Forge creates no container" in note


def test_the_contract_of_a_saved_plan_is_refused_too(work: Path) -> None:
    with pytest.raises(CLIError) as refused:
        contract_for_engines(_packaged("buckets", "shared", PREVIEW, binding=True))

    assert "Did you mean bucket?" in str(refused.value)


# ── a compute class in a bundle ───────────────────────────────────────────────

_POLICY = (
    "fluidComputePolicy: 1\nenvironments: [dev]\ndefaultEnvironment: dev\n"
    "snowflake:\n  classes:\n    small:\n      warehouses: {dev: W}\n"
)


def _classed(resources: Dict[str, Any], version: str) -> Dict[str, Any]:
    contract = _product(
        builds=[
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS trip_id"},
                "outputs": ["trips"],
                "execution": {"runtime": {"platform": "snowflake", "resources": resources}},
            }
        ]
    )
    contract["exposes"][0]["binding"] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "D", "schema": "S", "table": "T"},
    }
    return _moved(contract, version)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "resources, policy, said",
    [
        ({"computeClass": "small"}, None, "computeClass needs fluid.compute.yaml"),
        ({"computeClass": "huge"}, _POLICY, "'huge' is not in"),
        ({"computeClass": "small", "warehouse": "W"}, _POLICY, "cannot be used together"),
    ],
    ids=["no policy", "no such class", "beside a warehouse"],
)
def test_a_bundle_checks_the_compute_class(
    work: Path, capsys: Any, caplog: Any, version: str, resources: Any, policy: Any, said: str
) -> None:
    (work / "fluid.workspace.yaml").write_text("version: 1\n", encoding="utf-8")
    if policy is not None:
        (work / "fluid.compute.yaml").write_text(policy, encoding="utf-8")
    _write(work, _classed(resources, version))

    code, out = _run("bundle contract.fluid.yaml --format tgz --out b.tgz", capsys, caplog)

    assert code != 0 and said in out, out
    assert not (work / "b.tgz").exists()
    if version == PREVIEW and "not in" in said:  # the one refusal that names the place
        assert f"extensions.{ext.SNOWFLAKE}.computeClass" in out


@pytest.mark.parametrize("version", VERSIONS)
def test_verify_computes_the_digest_with_the_same_check(work: Path, version: str) -> None:
    from fluid_build.cli.verify import _contract_bundle_digest
    from fluid_build.compute_policy import ComputePolicyError

    (work / "fluid.workspace.yaml").write_text("version: 1\n", encoding="utf-8")
    _write(work, _classed({"computeClass": "small"}, version))

    with pytest.raises(ComputePolicyError, match="computeClass needs"):
        _contract_bundle_digest(str(work / "contract.fluid.yaml"), None)


# ── a secret pasted into an alert route ───────────────────────────────────────

_URL = "https://hooks.slack.com/services/T0AAAAAAA/B0BBBBBBB/abcdEFGHijklMNOPqrst"  # pragma: allowlist secret
_WORD = "hunter2-SuperSecret-9912"
#: Each with the text that may not be printed.
PASTED = {
    "connection": {"routes": [{"name": "t", "kind": "webhook", "connection": _URL[8:]}]},
    "severity": {"routes": [{"name": "t", "kind": "slack", "severity": _WORD}]},
    "format": {"routes": [{"name": "t", "kind": "webhook", "connection": "c", "format": _WORD}]},
    "from": {"routes": [{"name": "t", "kind": "email", "to": ["a@b.ch"], "from": _WORD}]},
    "to": {"routes": [{"name": "t", "kind": "email", "to": [_WORD]}]},
    "kind": {"routes": [{"name": "t", "kind": _WORD}]},
    "events": {"routes": [{"name": "t", "kind": "slack", "events": [_WORD]}]},
    "name": {"routes": [{"name": _URL, "kind": "slack"}]},
    "sla": {"sla": _WORD, "routes": []},
    "alerts": _WORD,
    "routes": {"routes": _WORD},
    "options": {"routes": [{"name": "t", "kind": "slack", "options": _WORD}]},
    "a member of a route": {"routes": [{"name": "t", "kind": "slack", "url": _URL}]},
    "a key of a route": {"routes": [{"name": "t", "kind": "slack", _URL: "x"}]},
    "a key of alerts": {_URL: 1},
}
SHOWING = [
    "validate contract.fluid.yaml",
    "validate contract.fluid.yaml --format json",
    "plan contract.fluid.yaml --out plan.json",
    "apply contract.fluid.yaml --dry-run --yes",
    "generate iac contract.fluid.yaml --out tofu",
    "diff contract.fluid.yaml --baseline base.fluid.yaml",
    "test contract.fluid.yaml",
    "bundle contract.fluid.yaml --format tgz --out b.tgz",
    "generate schedule contract.fluid.yaml --scheduler airflow -o dags",
]


def _secret_of(alerts: Any) -> str:
    return _WORD if _WORD in json.dumps(alerts) else _URL[-20:]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("command", SHOWING)
@pytest.mark.parametrize("where", PASTED)
def test_no_command_prints_what_was_pasted_into_an_alert(
    work: Path, capsys: Any, caplog: Any, where: str, command: str, version: str
) -> None:
    alerts = PASTED[where]
    _write(work, _moved(_product(alerts=copy.deepcopy(alerts)), version))
    _write(work, _moved(_product(), version), "base.fluid.yaml")

    _code, said = _run(command, capsys, caplog)

    assert _secret_of(alerts) not in said
    assert _URL[-20:].replace("/", "~1") not in said, "the pointer"


# ── the places in notes and DAG comments ──────────────────────────────────────


def _maintained() -> Dict[str, Any]:
    contract = local_contract()
    contract["exposes"][0]["iceberg"] = {"maintenance": {"schedule": "0 3 * * *", "compaction": {}}}
    return contract


@pytest.mark.parametrize("scheduler", ["dagster", "prefect"])
@pytest.mark.parametrize("version", VERSIONS)
def test_the_note_of_another_scheduler_names_the_place(
    work: Path, capsys: Any, caplog: Any, version: str, scheduler: str
) -> None:
    _write(work, _moved(_maintained(), version))

    _code, said = _run(
        f"generate schedule contract.fluid.yaml --scheduler {scheduler} -o out", capsys, caplog
    )

    old = "a table's iceberg.maintenance (backend spark)"
    new = f"a table's extensions.{ext.OPERATIONS}.icebergMaintenance (backend spark)"
    assert (new if version == PREVIEW else old) in said, said


@pytest.mark.parametrize("version", VERSIONS)
def test_the_comments_of_a_dag_name_the_place(
    work: Path, capsys: Any, caplog: Any, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    monkeypatch.setenv("FLUID_SPARK_LOCAL_NAMESPACE_ALLOWLIST", "fluid/commerce")
    maintained = _maintained()
    alerted = yaml.safe_load(DEMO_CONTRACT)
    alerted["fluidVersion"] = "0.7.7"
    del alerted["builds"][0]["properties"]["source"]["connection"]["password"]
    alerted["alerts"] = {"routes": [{"name": "chat", "kind": "slack"}]}
    text = ""
    for name, contract in (("maintained", maintained), ("alerted", alerted)):
        _write(work, _moved(contract, version), f"{name}.fluid.yaml")
        code, said = _run(
            f"generate schedule {name}.fluid.yaml --scheduler airflow -o {name}", capsys, caplog
        )
        assert code == 0, said
        text += "".join(path.read_text(encoding="utf-8") for path in (work / name).rglob("*.py"))

    upkeep = f"exposes[].extensions.{ext.OPERATIONS}.icebergMaintenance.schedule"
    alerts = f"extensions.{ext.OPERATIONS}.alerts.routes"
    if version == PREVIEW:
        assert upkeep in text and alerts in text
        assert "exposes[].iceberg.maintenance" not in text
        assert text.count("alerts.routes") == text.count(alerts)
    else:
        assert "exposes[].iceberg.maintenance.schedule" in text and "alerts.routes" in text
        assert "extensions." not in text


# ── what else the schema holds back, at its new place ──────────────────────────

_PASSWORD = "s3cr3t-Passw0rd-7781"  # pragma: allowlist secret


def _with_registry(registry: Dict[str, Any], *, stream: bool) -> Dict[str, Any]:
    """A registry of a topic the product writes, or of the one a stream build reads."""
    if stream:
        source = {"kind": "kafka", "topic": "t", "format": "avro", "registry": registry}
        source["schema"] = [{"name": "trip_id", "type": "integer"}]
        build = {
            "id": "load",
            "pattern": "embedded-logic",
            "engine": "spark",
            "outputs": ["trips"],
            "properties": {"sql": "SELECT trip_id FROM t", "stream": source},
        }
        return _product(builds=[build])
    contract = _product()
    contract["exposes"][0]["binding"] = {
        "platform": "kafka",
        "format": "kafka_topic",
        "location": {"topic": "trips"},
        "properties": {"registry": registry},
    }
    return contract


def _masked() -> Dict[str, Any]:
    contract = _product()
    rule = {"column": "trip_id", "strategy": "hash", "params": {"secretEnv": _PASSWORD}}
    contract["exposes"][0]["policy"] = {"privacy": {"masking": [rule]}}
    return contract


_KIND = {"kind": "confluent"}
HELD = {
    f"{place}: {what}": (registry, place == "stream")
    for place in ("binding", "stream")
    for what, registry in {
        "url": {**_KIND, "url": f"https://user:{_PASSWORD}@registry.example.com"},
        "auth": {**_KIND, "url": "https://registry.example.com", "auth": _PASSWORD},
        "secretRef": {
            **_KIND,
            "url": "https://registry.example.com",
            "auth": {"secretRef": _PASSWORD},
        },
    }.items()
}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("command", SHOWING[:-1])
@pytest.mark.parametrize("where", [*HELD, "secretEnv of a mask"])
def test_what_0_7_7_holds_back_is_held_back_at_its_new_place(
    work: Path, capsys: Any, caplog: Any, where: str, command: str, version: str
) -> None:
    if where in HELD:
        registry, stream = HELD[where]
        contract = _with_registry(copy.deepcopy(registry), stream=stream)
    else:
        contract = _masked()
    _write(work, _moved(contract, version))
    _write(work, _moved(_product(), version), "base.fluid.yaml")

    _code, said = _run(command, capsys, caplog)

    assert _PASSWORD not in said
